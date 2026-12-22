import os
import json
import time
import threading
from typing import Optional
from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel
from app import vehicle_controller, navigator, ab_navigator, missie_volger, geofence, gps_system, config
from app.services.missie_volger import MissieOpslag, controleer_naam

try:
    from app.vision.streamer import VisionStreamer
    vision_streamer = VisionStreamer(config)
    vision_streamer.start()
except Exception as e:
    print(f"⚠️ WAARSCHUWING: Camera/AI module uitgeschakeld wegens fout: {e}")
    vision_streamer = None

router = APIRouter()
AB_LIJNEN_FILE = 'data/ab_line.json'
WAYPOINTS_FILE = 'data/waypoints.json'

class ManualDriveCommand(BaseModel):
    speed_kmh: float
    steering_percentage: float
    # Wie er rijdt (een naam per apparaat / browservenster). Optioneel: oude
    # clients en scripts sturen niets en tellen samen als één bestuurder.
    bron: Optional[str] = None


class Bestuurder:
    """
    Eén apparaat tegelijk aan het stuur. Rijdt de telefoon, dan kan een tweede
    scherm (de desktop-app, een andere telefoon) niet tegelijk commando's
    sturen: om de beurt een ander commando is erger dan geen van beide. Wie
    rijdt houdt het stuur tot hij loslaat (snelheid 0) of zijn dodemansknop
    verloopt. De noodstop (/api/stop) werkt altijd, vanaf elk apparaat.

    Na een noodstop moet wie er reed eerst LOSLATEN. Zijn schuif staat dan nog
    op rijden en stuurt tien keer per seconde een commando: zonder dit slot
    reed de robot 0,1 s na de stop gewoon weer weg.
    """
    ONBEKEND = "onbekend apparaat"

    def __init__(self):
        self._lock = threading.Lock()
        self.bron = None
        self._tot = 0.0
        self._gestopt = None            # wie reed er toen de noodstop kwam
        self._gestopt_tot = 0.0

    def neem(self, bron, rijdt, timeout_s):
        """None als 'bron' nu mag sturen, anders de reden waarom niet."""
        bron = bron or self.ONBEKEND
        nu = time.monotonic()
        with self._lock:
            if bron == self._gestopt:
                if rijdt and nu < self._gestopt_tot:
                    self._gestopt_tot = nu + timeout_s      # houdt vast: het slot blijft
                    return "gestopt: laat de snelheid eerst los (naar 0)"
                self._gestopt = None
            if self.bron is not None and bron != self.bron and nu < self._tot:
                return f"een ander apparaat rijdt nu ({self.bron})"
            if rijdt:
                self.bron, self._tot = bron, nu + timeout_s
            else:
                self.bron = None
            return None

    def noodstop(self, timeout_s):
        """Wie nu rijdt moet eerst loslaten (snelheid 0, of zo lang stil)."""
        nu = time.monotonic()
        with self._lock:
            if self.bron is not None and nu < self._tot:
                self._gestopt, self._gestopt_tot = self.bron, nu + timeout_s
            self.bron = None


bestuurder = Bestuurder()
# Een rijcommando en een noodstop gaan nooit door elkaar: een commando dat al
# onderweg was mag de wielen niet NA de stop alsnog laten draaien.
_rij_slot = threading.Lock()


class SteeringEnableCommand(BaseModel):
    enable: bool
    wheel: Optional[str] = None      # None = beide voorwielen, anders 'left' of 'right'

class SteeringZeroCommand(BaseModel):
    wheel: Optional[str] = None      # None = beide voorwielen, anders 'left' of 'right'

class SteeringJogCommand(BaseModel):
    left_delta: float = 0.0
    right_delta: float = 0.0

class ABMissionCommand(BaseModel):
    work_width_m: float
    field_length_m: float
    speed_kmh: float
    lat_a: float
    lon_a: float
    lat_b: float
    lon_b: float
    # Optional: de frontend stuurt null voor een veld zonder waarde (bv. een
    # lijn zonder baan_volgorde in de json). Pydantic 2 weigert null anders
    # met een 422, ook al is de standaardwaarde None.
    lookahead_m: Optional[float] = None
    turn_speed_kmh: Optional[float] = None
    # Missieplan uit data/ab_line.json (gemaakt met AB_mission_maker.py).
    # Zonder deze velden rijdt hij gewoon 0,1,2,... zoals vroeger.
    swath_order: Optional[list] = None
    aantal_banen: Optional[int] = None
    banen_overslaan: int = 1
    kopakker_extra_m: Optional[float] = None
    kant: str = "rechts"

class ABSliderUpdateCommand(BaseModel):
    lookahead_m: Optional[float] = None
    target_speed_kmh: Optional[float] = None
    turn_speed_kmh: Optional[float] = None

class PurePursuitStartCommand(BaseModel):
    target_speed_kmh: float
    lookahead_distance: float
    gain: float

class DirectPurePursuitCommand(BaseModel):
    lat: float
    lon: float
    target_speed_kmh: float
    lookahead_distance: float
    gain: float

class SliderUpdateCommand(BaseModel):
    target_speed_kmh: Optional[float] = None
    lookahead_distance: Optional[float] = None
    gain: Optional[float] = None

class Waypoint(BaseModel):
    lat: float
    lon: float
    way_point_name: Optional[str] = None

class MissieStartCommand(BaseModel):
    naam: str
    hervat: bool = False
    max_kmh: Optional[float] = None

class MissieUpdateCommand(BaseModel):
    max_kmh: Optional[float] = None
    lookahead_m: Optional[float] = None

class OverbrugCommand(BaseModel):
    seconden: Optional[float] = None

def stop_navigators():
    for nav in (navigator, ab_navigator, missie_volger):
        if nav.is_active:
            nav.stop()

def stop_alle_navigatie():
    stop_navigators()
    # Wie een navigator start of stopt, rijdt niet meer met een overbrugde geofence.
    geofence.stop_overbrugging()

def stop_alles():
    """
    Noodstop. EERST de wielen, dan pas de navigators: op hun thread wachten kan
    een seconde duren. Daarna nog een keer de wielen, voor het geval er net nog
    een rijcommando onderweg was.
    """
    vehicle_controller.stop()
    with _rij_slot:
        bestuurder.noodstop(vehicle_controller.manual_timeout_s)
        stop_alle_navigatie()
        vehicle_controller.stop()

def lees_lijst(pad):
    """Een lijst uit een json-bestand; leeg als het er niet is of onleesbaar is."""
    try:
        with open(pad, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return []

def bewaar_waypoints(data):
    # Via een tijdelijk bestand: valt de stroom weg tijdens het schrijven, dan
    # staat de oude route er nog.
    os.makedirs(os.path.dirname(WAYPOINTS_FILE), exist_ok=True)
    tmp = WAYPOINTS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    os.replace(tmp, WAYPOINTS_FILE)

def geofence_kort():
    poort = geofence.poort()
    return {"toestand": geofence.toestand, "reden": poort.reden, "vooruit": poort.vooruit,
            "achteruit": poort.achteruit, "overbrugd_s": round(geofence.overbrugd_s, 1),
            "kaart": geofence.kaart_info is not None, "waarschuwing": geofence.waarschuwing}

@router.get("/status")
def get_status():
    pos = gps_system.get_current_position()
    pos.update({
        "gnss": gps_system.get_diagnostics(),
        "navigator_active": navigator.is_active,
        "nav_state": navigator.state,
        "nav_message": navigator.status_message,
        "ab_active": ab_navigator.is_active,
        "ab_state": ab_navigator.state,
        "ab_message": ab_navigator.status_message,
        "current_wp": navigator.current_wp_index if navigator.is_active else 0,
        "current_swath": ab_navigator.current_swath if ab_navigator.is_active else 0,
        # Voortgang door de werkvolgorde, plus of hij in het gewas of op de
        # kopakker rijdt - handig om straks een werktuig aan te koppelen.
        "ab_baan_nr": ab_navigator.order_index + 1 if ab_navigator.is_active else 0,
        "ab_totaal_banen": len(ab_navigator.swath_order),
        "ab_in_werkzone": ab_navigator.in_werkzone,
        "missie_actief": missie_volger.is_active,
        "missie_state": missie_volger.state,
        "missie_message": missie_volger.status_message,
        # Geofence: staat een rijrichting dicht, en waarom (alles in /api/geofence).
        "geofence": geofence_kort(),
        # Kort overzicht van de aandrijving; alles staat in /api/motors.
        "drive_fault": vehicle_controller.drive_fault,
        "accu_v": vehicle_controller.motor_controller.battery_voltage()
    })
    return pos

@router.get("/ab_lijnen")
def get_ab_lijnen():
    return lees_lijst(AB_LIJNEN_FILE)

@router.post("/stop")
def noodstop():
    stop_alles()
    return {"status": "stopped"}

@router.get("/info")
def info():
    """
    Wat voor robot dit is: maten, grenzen en instellingen die een ander
    programma nodig heeft om hem te tekenen en te volgen (de desktop-app in
    de stand 'live meekijken'). Geen poorten, wachtwoorden of camera.
    """
    delen = ("vehicle", "steering", "vesc", "battery", "gnss", "geofence", "navigation", "missie")
    return {
        "naam": "Bruut OpenAgbot",
        "api": 2,
        "simulatie": config.get("system", {}).get("os") == "sim",
        "config": {k: config[k] for k in delen if k in config},
        "max_center_angle_degrees": vehicle_controller.max_center_angle,
    }

@router.post("/nav/manual_drive")
def manual_drive(cmd: ManualDriveCommand):
    with _rij_slot:
        return _manual_drive(cmd)

def _manual_drive(cmd):
    # Eén apparaat tegelijk, en na een noodstop eerst loslaten.
    geweigerd = bestuurder.neem(cmd.bron, cmd.speed_kmh != 0.0, vehicle_controller.manual_timeout_s)
    if geweigerd:
        if cmd.speed_kmh != 0.0:
            vehicle_controller.aandrijf_log.gebeurtenis(f"handmatig geweigerd: {geweigerd}")
        return {"status": "blocked", "msg": geweigerd}
    # Niet via stop_alle_navigatie(): handmatig rijden is juist waar een
    # overbrugde geofence voor bedoeld is.
    stop_navigators()
    # Schaal op de maximale MIDDENHOEK, niet op de wiellimiet uit de config.
    # Het binnenste voorwiel staat bij Ackermann scherper dan het virtuele
    # midden; zou de schuif op de wiellimiet schalen, dan doet het laatste stuk
    # van zijn bereik niets omdat de VehicleController het toch afkapt.
    max_angle = vehicle_controller.max_center_angle
    actual_angle = (cmd.steering_percentage / 100.0) * max_angle
    # Handmatig mag achteruit (negatieve speed_kmh); de navigators rijden alleen
    # vooruit. Dodemansknop: de frontend herhaalt dit commando zolang er gereden
    # wordt; valt dat weg (wifi, telefoon op slot), dan stopt hij vanzelf.
    vehicle_controller.drive(cmd.speed_kmh, actual_angle, allow_reverse=True,
                             timeout_s=vehicle_controller.manual_timeout_s, bron="handmatig")
    fout = vehicle_controller.drive_fault
    if fout:
        return {"status": "blocked", "msg": fout}
    # Geofence: de gevraagde richting staat dicht (de andere kan nog open zijn).
    poort = geofence.poort()
    if (cmd.speed_kmh > 0 and not poort.vooruit) or (cmd.speed_kmh < 0 and not poort.achteruit):
        return {"status": "blocked", "msg": f"geofence: {poort.reden}"}
    return {"status": "driving"}

# --- Aandrijflog (app/services/aandrijf_log.py): wat er naar de VESC's gaat en terugkomt ---
@router.get("/aandrijflog")
def aandrijflog_status(regels: int = 50, stap: int = 5):
    return vehicle_controller.aandrijf_log.status(regels=min(max(regels, 1), 500), stap=stap)

@router.post("/aandrijflog/start")
def aandrijflog_start():
    return {"status": "ok", "naam": vehicle_controller.aandrijf_log.start()}

@router.post("/aandrijflog/stop")
def aandrijflog_stop():
    return {"status": "ok", "naam": vehicle_controller.aandrijf_log.stop()}

@router.post("/aandrijflog/bewaar")
def aandrijflog_bewaar():
    """De laatste minuut uit het geheugen naar een bestand, ook zonder opname."""
    naam = vehicle_controller.aandrijf_log.bewaar_terug()
    if naam is None:
        raise HTTPException(status_code=409, detail="nog niets in het geheugen")
    return {"status": "ok", "naam": naam}

@router.get("/aandrijflog/bestand/{naam}")
def aandrijflog_download(naam: str):
    pad = vehicle_controller.aandrijf_log.pad(naam)
    if pad is None:
        raise HTTPException(status_code=404, detail="logbestand niet gevonden")
    return FileResponse(pad, media_type="text/csv", filename=naam)

@router.delete("/aandrijflog/bestand/{naam}")
def aandrijflog_verwijder(naam: str):
    if not vehicle_controller.aandrijf_log.verwijder(naam):
        raise HTTPException(status_code=404, detail="niet gevonden, of de opname loopt nog")
    return {"status": "ok"}

@router.get("/motors")
def motors_status():
    """
    Alle telemetrie van beide VESC's (per wiel onder 'wheels'), de totalen van
    de accu, de grenzen in eRPM en km/h, en wat de regellus nu vraagt.
    """
    return vehicle_controller.status()

@router.post("/motors/reset")
def motors_reset():
    """Vrijgeven na een stall of oververhitting; het voertuig blijft staan tot het volgende commando."""
    vehicle_controller.reset_drive_faults()
    return {"status": "reset", "fault": vehicle_controller.drive_fault}

@router.post("/steering/enable")
def toggle_steering(cmd: SteeringEnableCommand):
    steering = vehicle_controller.stepper_steering
    try:
        if cmd.enable:
            steering.enable(cmd.wheel)
        else:
            steering.disable(cmd.wheel)
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    return {"status": "success"}

@router.post("/steering/zero")
def zero_steering(cmd: SteeringZeroCommand = None):
    """
    Nulpunt instellen. Zonder body worden beide voorwielen genuld; met
    {"wheel": "left"} of {"wheel": "right"} kalibreer je er een apart.
    Dat laatste is nodig omdat elk voorwiel zijn eigen mechanische nulpunt
    heeft: staan ze niet exact gelijk, dan blijft er spanning op de vooras.
    """
    try:
        vehicle_controller.stepper_steering.set_zero(cmd.wheel if cmd else None)
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    return {"status": "success"}

@router.post("/steering/jog")
def jog_steering(cmd: SteeringJogCommand):
    """
    Relatieve verplaatsing per wiel in graden, voor het fijn uitlijnen tijdens
    het kalibreren. Werkt alleen op een wiel dat vastgezet (enabled) is.
    """
    vehicle_controller.stepper_steering.jog(cmd.left_delta, cmd.right_delta)
    return {"status": "success"}

@router.get("/steering/status")
def steering_status():
    """Actuele stand van beide voorwielen plus de geldende limieten."""
    steering = vehicle_controller.stepper_steering.get_status()
    return {
        "status": "success" if steering else "no_reply",
        "steering": steering,
        "max_wheel_angle_degrees": vehicle_controller.max_steer_angle,
        "max_center_angle_degrees": vehicle_controller.max_center_angle
    }

@router.post("/nav/start_ab")
def start_ab_mission(cmd: ABMissionCommand):
    stop_alle_navigatie()
    if not ab_navigator.set_ab_line(cmd.lat_a, cmd.lon_a, cmd.lat_b, cmd.lon_b):
        return {"status": "error", "msg": "Ongeldige A-B coördinaten"}
    # Lijnvolging-tuning toepassen vóór de start (indien meegegeven)
    if cmd.lookahead_m is not None:
        ab_navigator.lookahead_m = cmd.lookahead_m
    if cmd.turn_speed_kmh is not None:
        ab_navigator.turn_speed_kmh = cmd.turn_speed_kmh
    ab_navigator.start_mission(
        cmd.work_width_m, cmd.field_length_m, cmd.speed_kmh,
        swath_order=cmd.swath_order,
        aantal_banen=cmd.aantal_banen,
        banen_overslaan=cmd.banen_overslaan,
        kopakker_extra_m=cmd.kopakker_extra_m,
        kant=cmd.kant
    )
    return {
        "status": "started",
        "baan_volgorde": ab_navigator.swath_order,
        "kopakker_extra_m": ab_navigator.headland_overrun_m
    }

@router.post("/nav/update_ab_sliders")
def update_ab_sliders(cmd: ABSliderUpdateCommand):
    """Live aanpassen van de AB-lijnvolging (werkt ook tijdens een lopende missie)."""
    if cmd.lookahead_m is not None:
        ab_navigator.lookahead_m = cmd.lookahead_m
    if cmd.target_speed_kmh is not None:
        ab_navigator.target_speed_kmh = cmd.target_speed_kmh
    if cmd.turn_speed_kmh is not None:
        ab_navigator.turn_speed_kmh = cmd.turn_speed_kmh
    return {
        "status": "Parameters geupdate",
        "lookahead_m": ab_navigator.lookahead_m,
        "target_speed_kmh": ab_navigator.target_speed_kmh,
        "turn_speed_kmh": ab_navigator.turn_speed_kmh
    }

@router.get("/ab/plan")
def ab_plan():
    """Het geplande rijpad van de lopende (of laatst gestarte) AB-missie, in lat/lon."""
    plan = ab_navigator.plan()
    if plan is None:
        return {"status": "leeg"}
    return {"status": "ok", "plan": plan}

@router.post("/ab/preview")
def ab_preview(cmd: ABMissionCommand):
    """
    Het rijpad voor deze instellingen, zonder te starten: hetzelfde bericht
    als /nav/start_ab. Rekent met dezelfde code als de missie zelf; een
    lopende missie merkt er niets van.
    """
    plan = ab_navigator.preview(
        cmd.lat_a, cmd.lon_a, cmd.lat_b, cmd.lon_b,
        cmd.work_width_m, cmd.field_length_m,
        swath_order=cmd.swath_order,
        aantal_banen=cmd.aantal_banen,
        banen_overslaan=cmd.banen_overslaan,
        kopakker_extra_m=cmd.kopakker_extra_m,
        kant=cmd.kant
    )
    if plan is None:
        return {"status": "error",
                "msg": "A en B vallen samen: de baanrichting volgt uit de neus van de robot, en die heeft nog geen GPS-fix."}
    return {"status": "ok", "plan": plan}

@router.get("/ab/live")
def ab_live(spoor_vanaf: int = 0):
    """
    Alles wat de kaart een paar keer per seconde nodig heeft: de positie van
    de robot, de voortgang van de AB-missie en het stuk gereden spoor vanaf
    punt 'spoor_vanaf' (de kaart vraagt alleen op wat hij nog niet heeft).
    """
    vanaf, punten = ab_navigator.spoor_vanaf(spoor_vanaf)
    return {
        "pos": gps_system.get_current_position(),
        "ab": {
            "actief": ab_navigator.is_active,
            "state": ab_navigator.state,
            "bericht": ab_navigator.status_message,
            "order_index": ab_navigator.order_index,
            "baan": ab_navigator.current_swath,
            "totaal_banen": len(ab_navigator.swath_order),
            "voltooid": ab_navigator.voltooid,
            "plan_versie": ab_navigator.plan_versie,
            "missie_nr": ab_navigator.missie_nr
        },
        "spoor": {"vanaf": vanaf, "punten": punten}
    }

@router.get("/waypoints")
def get_waypoints():
    return lees_lijst(WAYPOINTS_FILE)

@router.post("/waypoints")
def add_waypoint(wp: Waypoint):
    waypoints = lees_lijst(WAYPOINTS_FILE)
    naam = wp.way_point_name.strip() if wp.way_point_name else ""
    if not naam:
        naam = f"point {len(waypoints) + 1}"
    waypoints.append({"way_point_name": naam, "lat": wp.lat, "lon": wp.lon})
    bewaar_waypoints(waypoints)
    return {"status": "success", "total": len(waypoints)}

@router.put("/waypoints")
def vervang_waypoints(waypoints: list[Waypoint]):
    """Alle waypoints in een keer vervangen (een route van duizenden punten in een verzoek)."""
    data = [{"way_point_name": (wp.way_point_name or "").strip() or f"point {i + 1}",
             "lat": wp.lat, "lon": wp.lon} for i, wp in enumerate(waypoints)]
    bewaar_waypoints(data)
    return {"status": "success", "total": len(data)}

@router.delete("/waypoints")
def clear_waypoints():
    bewaar_waypoints([])
    return {"status": "cleared"}

# ----------------------------------------------------------------------
#  Kaart en geofence (data/kaart.json) - geldt altijd, ook handmatig
# ----------------------------------------------------------------------
@router.get("/kaart")
def get_kaart():
    """De veiligheidskaart zoals hij op de robot staat."""
    try:
        kaart = geofence.lees_kaart()
    except Exception as e:
        return {"status": "error", "msg": f"kaart onleesbaar: {e}"}
    if kaart is None:
        return {"status": "leeg"}
    return {"status": "ok", "kaart": kaart}

@router.put("/kaart")
def put_kaart(kaart: dict = Body(...)):
    """Nieuwe kaart (formaat openagbot.kaart). Wordt gecontroleerd, bewaard en geldt direct."""
    try:
        info = geofence.bewaar_kaart(kaart)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"status": "ok", "kaart": info}

@router.delete("/kaart")
def delete_kaart():
    """Kaart weghalen: daarna is er geen geofence meer buiten een missie."""
    stop_alle_navigatie()
    geofence.wis_kaart()
    return {"status": "gewist"}

@router.get("/geofence")
def geofence_status():
    status = geofence.status()
    status["omtrek"] = geofence.omtrek()
    return status

@router.post("/geofence/overbruggen")
def geofence_overbruggen(cmd: OverbrugCommand = None):
    """
    Bewaking tijdelijk overbruggen om met de hand uit een verboden gebied te
    rijden: langzaam, en alleen handmatig (een lopende missie stopt).
    """
    stop_alle_navigatie()
    vehicle_controller.stop()
    duur = geofence.overbrug(cmd.seconden if cmd else None)
    return {"status": "overbrugd", "seconden": duur, "max_kmh": geofence.overbrug_kmh}

@router.delete("/geofence/overbruggen")
def geofence_overbrugging_stoppen():
    geofence.stop_overbrugging()
    return {"status": "bewaking actief"}

# ----------------------------------------------------------------------
#  Veldmissies (data/missies/<naam>.json, gemaakt in openagbot-fieldsim)
# ----------------------------------------------------------------------
@router.get("/missies")
def get_missies():
    missies = MissieOpslag.lijst()
    return {"missies": missies,
            "voortgang": {m["naam"]: missie_volger.voortgang_op_schijf(m["naam"])
                          for m in missies if "fout" not in m}}

@router.get("/missies/{naam}")
def get_missie(naam: str):
    try:
        data = MissieOpslag.lees(naam)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if data is None:
        raise HTTPException(404, f"missie '{naam}' staat niet op de robot")
    return data

@router.put("/missies/{naam}")
def put_missie(naam: str, missie: dict = Body(...)):
    """Missiebestand (openagbot.veldmissie) op de robot zetten. Start niets."""
    if missie_volger.is_active and missie_volger.naam == naam:
        raise HTTPException(409, "deze missie rijdt nu; stop hem eerst")
    try:
        return {"status": "ok", "missie": MissieOpslag.bewaar(controleer_naam(naam), missie)}
    except ValueError as e:
        raise HTTPException(400, str(e))

@router.delete("/missies/{naam}")
def delete_missie(naam: str):
    if missie_volger.is_active and missie_volger.naam == naam:
        raise HTTPException(409, "deze missie rijdt nu; stop hem eerst")
    try:
        return {"status": "gewist" if MissieOpslag.wis(naam) else "bestond niet"}
    except ValueError as e:
        raise HTTPException(400, str(e))

@router.post("/missie/start")
def start_missie(cmd: MissieStartCommand):
    stop_alle_navigatie()
    try:
        controleer_naam(cmd.naam)
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    reden = missie_volger.start(cmd.naam, hervat=cmd.hervat, max_kmh=cmd.max_kmh)
    if reden:
        return {"status": "error", "msg": reden}
    return {"status": "started", "missie": missie_volger.status()}

@router.post("/missie/stop")
def stop_missie():
    """Missie stoppen; de voortgang blijft bewaard (start met hervat = true gaat verder)."""
    stop_alles()
    return {"status": "stopped", "missie": missie_volger.status()}

@router.post("/missie/vrijgeven")
def missie_vrijgeven():
    """Vrijgave voor de doorgang (oversteek) waar de missie op wacht."""
    if not missie_volger.vrijgeven():
        return {"status": "error", "msg": "de missie wacht niet op vrijgave"}
    return {"status": "vrijgegeven"}

@router.post("/missie/update")
def missie_update(cmd: MissieUpdateCommand):
    """Live aanpassen: bovengrens voor de snelheid (0 of null = snelheden van de missie) en de lookahead in bochten."""
    # Alleen aanpassen wat er in het bericht staat: wie alleen de lookahead
    # verzet, haalt de snelheidsgrens er niet mee weg.
    if "max_kmh" in cmd.model_fields_set:
        missie_volger.max_kmh = cmd.max_kmh or None
    if cmd.lookahead_m is not None:
        missie_volger.lookahead_m = max(0.5, min(5.0, cmd.lookahead_m))
    return {"status": "ok", "max_kmh": missie_volger.max_kmh, "lookahead_m": missie_volger.lookahead_m}

@router.get("/missie/live")
def missie_live(spoor_vanaf: int = 0):
    """Alles wat het tabblad Veldmissie een paar keer per seconde nodig heeft."""
    vanaf, punten = missie_volger.spoor_vanaf(spoor_vanaf)
    gf = geofence.status()
    gf["omtrek"] = geofence.omtrek()
    return {
        "pos": gps_system.get_current_position(),
        "missie": missie_volger.status(),
        "geofence": gf,
        "spoor": {"vanaf": vanaf, "punten": punten},
    }

@router.post("/nav/start_pure_pursuit")
def start_pure_pursuit(cmd: PurePursuitStartCommand):
    stop_alle_navigatie()
    waypoints = lees_lijst(WAYPOINTS_FILE)
    if not waypoints:
        return {"status": "error", "msg": "Geen waypoints geladen"}
    navigator.lookahead_distance = cmd.lookahead_distance
    navigator.load_route(waypoints, cmd.target_speed_kmh)
    navigator.start()
    return {"status": "Pure pursuit gestart"}

@router.post("/nav/start_pure_pursuit_direct")
def start_pure_pursuit_direct(cmd: DirectPurePursuitCommand):
    stop_alle_navigatie()
    navigator.lookahead_distance = cmd.lookahead_distance
    navigator.load_route([{"lat": cmd.lat, "lon": cmd.lon}], cmd.target_speed_kmh)
    navigator.start()
    return {"status": "Vloeiende route gestart"}

@router.post("/nav/update_sliders")
def update_sliders(cmd: SliderUpdateCommand):
    if cmd.target_speed_kmh is not None:
        navigator.target_speed_kmh = cmd.target_speed_kmh
    if cmd.lookahead_distance is not None:
        navigator.lookahead_distance = cmd.lookahead_distance
    return {"status": "Parameters geupdate"}

@router.get("/video_feed")
def video_feed():
    if not vision_streamer:
        return {"status": "error", "msg": "Camera feed niet beschikbaar"}
    return StreamingResponse(
        vision_streamer.get_mjpeg_stream(), 
        media_type="multipart/x-mixed-replace; boundary=frame"
    )

@router.get("/weeds")
def get_weeds():
    if not vision_streamer:
        return []
    if hasattr(vision_streamer, 'get_latest_weeds'):
        return vision_streamer.get_latest_weeds()
    return []