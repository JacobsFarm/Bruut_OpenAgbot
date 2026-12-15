#!/usr/bin/env bash
# Eenmalig draaien op de robot (Jetson): daarna start de app vanzelf zodra de
# Jetson stroom krijgt. Crasht de app, dan start hij na 5 s opnieuw (stilstaand).
#
# Gebruik:   sudo bash setup/install_app_autostart.sh            (installeren en starten)
#            sudo bash setup/install_app_autostart.sh --remove   (weer verwijderen)
#
# De CAN-bus heeft zijn eigen script: setup/install_can_autostart.sh

set -e

NAME=bruut-agbot
SERVICE=/etc/systemd/system/$NAME.service
DIR="$(dirname "$(dirname "$(readlink -f "$0")")")"

if [ "$(id -u)" != 0 ]; then
    echo "Draai dit script met sudo: sudo bash $0 $*"
    exit 1
fi

if [ "$1" = "--remove" ]; then
    systemctl disable --now "$NAME" 2>/dev/null || true
    rm -f "$SERVICE"
    systemctl daemon-reload
    echo "[app] automatisch starten verwijderd"
    exit 0
fi

# De app draait als de gewone gebruiker, niet als root
APP_USER="${SUDO_USER:-}"
if [ -z "$APP_USER" ] || [ "$APP_USER" = root ]; then
    echo "Draai dit met sudo vanuit je gewone account, niet als root."
    exit 1
fi

# Werkt Python ook zonder de instellingen uit je eigen terminal (.bashrc)?
if ! sudo -H -u "$APP_USER" bash -c '
        cd "$1" || exit 1
        for v in venv .venv; do [ -f "$v/bin/activate" ] && . "$v/bin/activate" && break; done
        python3 -c "import fastapi, uvicorn, serial, can"' _ "$DIR"; then
    echo "[app] GESTOPT: python3 van $APP_USER mist pakketten (zie de fout hierboven)."
    echo "[app] Gebruik je conda of een venv? Maak dan een venv in $DIR/venv. Er is niets geinstalleerd."
    exit 1
fi

# Draait de app al met de hand, dan eerst daar stoppen: nooit twee tegelijk
if ! systemctl is-active --quiet "$NAME" && pgrep -f 'python3? run\.py' >/dev/null; then
    echo "[app] GESTOPT: de app draait al. Stop hem eerst (Ctrl+C) en draai dit script opnieuw."
    exit 1
fi

cat > "$SERVICE" <<UNIT
[Unit]
Description=Bruut OpenAgbot
After=network.target
StartLimitIntervalSec=0

[Service]
User=$APP_USER
WorkingDirectory=$DIR
Environment=BRUUT_SERVICE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1
ExecStart=/bin/bash ./start.sh --no-can --wait
Restart=on-failure
RestartSec=5
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable "$NAME"
systemctl restart "$NAME"
echo "[app] klaar: de app start voortaan vanzelf. Dashboard: http://localhost:8000"
echo "[app] meekijken met de log: journalctl -u $NAME -f"
