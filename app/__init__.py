import os
import json
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from app.hardware.gps_logic import GpsSystem
from app.services.vehicle_controller import VehicleController
from app.services.navigator import Navigator
from app.services.ab_navigator import ABNavigator
from app.services.geofence import GeofenceBewaker
from app.services.missie_volger import MissieVolger

# Omgevingsvariabele AGBOT_CONFIG wint (sim_world start de backend zo met
# data/config.sim.json). Anders je eigen 'config.json' als die bestaat, en
# anders de meegeleverde 'config.example.json' (het sjabloon).
config_path = os.environ.get('AGBOT_CONFIG') or os.path.join('data', 'config.json')
if os.environ.get('AGBOT_CONFIG') and not os.path.exists(config_path):
    raise FileNotFoundError(f"AGBOT_CONFIG wijst naar {config_path}, maar dat bestand bestaat niet")
if not os.path.exists(config_path):
    config_path = os.path.join('data', 'config.example.json')
    print(f"⚠️ Geen data/config.json gevonden, val terug op {config_path}")

print(f"⚙️  Configuratie geladen uit: {config_path}")
with open(config_path, 'r', encoding='utf-8') as f:
    config = json.load(f)

gps_system = GpsSystem(config)
vehicle_controller = VehicleController(config)
# Valt de heading (THS) even weg, dan overbrugt de GNSS-laag dat met het
# fietsmodel; daarvoor moet hij weten welke bocht er nu gestuurd wordt.
gps_system.krommings_bron = vehicle_controller.kromming
# De aandrijflog schrijft de RTK-positie mee.
vehicle_controller.gps_bron = gps_system.get_current_position
# Geofence (data/kaart.json): een poort in de regellus van de VehicleController,
# dus geldig voor elke navigator en voor handmatig rijden.
geofence = GeofenceBewaker(gps_system, config, kromming=vehicle_controller.kromming)
vehicle_controller.rij_poort = geofence.poort
navigator = Navigator(gps_system, vehicle_controller, config)
ab_navigator = ABNavigator(gps_system, vehicle_controller, config)
missie_volger = MissieVolger(gps_system, vehicle_controller, config, geofence)

from app.api.endpoints import router as api_router

@asynccontextmanager
async def lifespan(app):
    yield
    # Bij afsluiten (Ctrl+C) de navigatie stoppen en de wielen zelf stilzetten,
    # in plaats van te wachten tot de VESC-timeout ze uitzet.
    for nav in (navigator, ab_navigator, missie_volger):
        if nav.is_active:
            nav.stop()
    geofence.shutdown()
    vehicle_controller.shutdown()

def create_app():
    app = FastAPI(title="Bruut OpenAgbot", lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(api_router, prefix="/api")

    if os.path.exists("frontend/dist"):
        app.mount("/", StaticFiles(directory="frontend/dist", html=True), name="frontend")
    else:
        print("WAARSCHUWING: frontend/dist niet gevonden! Draai eerst 'npm run build' in je frontend map.")

    return app