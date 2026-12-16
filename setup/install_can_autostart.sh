#!/usr/bin/env bash
# Eenmalig draaien op de robot (Jetson): daarna komt de CAN-bus vanzelf online bij
# het opstarten en bij het inpluggen van de USB2CAN-adapter, zonder wachtwoord.
#
# Gebruik:   sudo bash setup/install_can_autostart.sh            (500000 bit/s)
#            sudo bash setup/install_can_autostart.sh 250000     (andere bitrate)
#            sudo bash setup/install_can_autostart.sh --remove   (weer verwijderen)

set -e

SERVICE=/etc/systemd/system/bruut-can@.service
RULE=/etc/udev/rules.d/80-bruut-can.rules
MODULES=/etc/modules-load.d/bruut-can.conf

if [ "$(id -u)" != 0 ]; then
    echo "Draai dit script met sudo: sudo bash $0 $*"
    exit 1
fi

if [ "$1" = "--remove" ]; then
    rm -f "$SERVICE" "$RULE" "$MODULES"
    systemctl daemon-reload
    udevadm control --reload
    echo "[can] automatisch starten verwijderd"
    exit 0
fi

BITRATE="${1:-500000}"
case "$BITRATE" in
    ''|*[!0-9]*) echo "Ongeldige bitrate: $BITRATE"; exit 1 ;;
esac

# Drivers bij het opstarten laden, in deze volgorde: eerst de CAN van de Jetson zelf
# (mttcan) zodat die can0 blijft, dan de InnoMaker-adapter (gs_usb) als can1.
# Andersom praat de app tegen de verkeerde poort.
printf 'mttcan\ngs_usb\n' > "$MODULES"

# Geen restart-ms: dat ondersteunt gs_usb niet (zie VESC/README_can.md)
cat > "$SERVICE" <<UNIT
[Unit]
Description=Bruut CAN-bus %i ($BITRATE bit/s)

[Service]
Type=oneshot
ExecStart=-/sbin/ip link set %i down
ExecStart=/sbin/ip link set %i type can bitrate $BITRATE loopback off
ExecStart=/sbin/ip link set %i up
UNIT

# Alleen de USB-adapter (gs_usb), niet can0 van de Jetson zelf (mttcan)
cat > "$RULE" <<'UDEV'
ACTION=="add", SUBSYSTEM=="net", DRIVERS=="gs_usb", TAG+="systemd", ENV{SYSTEMD_WANTS}+="bruut-can@%k.service"
UDEV

systemctl daemon-reload
udevadm control --reload
modprobe gs_usb || echo "[can] WAARSCHUWING: driver gs_usb laadt niet (zie setup/information/innomaker_usb2can_jetson_setup.json)"
udevadm settle || true

# Zit de adapter er al in, dan nu meteen aanzetten
found=0
for dev in /sys/class/net/*; do
    [ "$(basename "$(readlink -f "$dev/device/driver")")" = gs_usb ] || continue
    found=1
    name="$(basename "$dev")"
    systemctl restart "bruut-can@$name.service"
    echo "[can] $name online ($BITRATE bit/s)"
done
[ "$found" = 1 ] || echo "[can] geen adapter gevonden; de bus start zodra je hem inplugt"
echo "[can] klaar: voortaan is geen wachtwoord meer nodig"
