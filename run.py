import os
import shutil
import socket
import subprocess
import sys

import uvicorn


def stop_als_service_draait():
    """
    Nooit twee keer tegelijk: dan sturen twee programma's dezelfde motoren aan.
    Moet voor 'from app import ...' gebeuren, want die import opent de hardware.
    """
    if os.environ.get("BRUUT_SERVICE") or os.environ.get("AGBOT_CONFIG") or not shutil.which("systemctl"):
        return
    status = subprocess.run(["systemctl", "is-active", "bruut-agbot"],
                            capture_output=True, text=True).stdout.strip()
    if status in ("active", "activating", "reloading", "deactivating"):
        sys.exit("De app draait al op de achtergrond (automatisch gestart): http://localhost:8000\n"
                 "Zelf starten? Eerst stoppen met: sudo systemctl stop bruut-agbot")


if __name__ == '__main__':
    stop_als_service_draait()

from app import create_app

# Functie om het lokale IP-adres te vinden
def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # We maken geen echte verbinding, maar gebruiken dit om de interface te bepalen
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

# Initialiseer de FastAPI applicatie
app = create_app()

if __name__ == '__main__':
    local_ip = get_local_ip()
    print("🚀 Bruut OpenAgbot Server start op...")
    print(f"👉 Toegang via de robot zelf: http://localhost:8000")
    print(f"👉 Toegang via het netwerk (Wifi/Hotspot): http://{local_ip}:8000")
    
    # Start de webserver op 0.0.0.0 zodat deze op alle interfaces luistert
    # timeout_graceful_shutdown: een open camerabeeld in de browser mag het afsluiten
    # (en dus het stilzetten van de wielen) niet ophouden.
    uvicorn.run("run:app", host="0.0.0.0", port=8000, reload=False, access_log=False,
                timeout_graceful_shutdown=2)
