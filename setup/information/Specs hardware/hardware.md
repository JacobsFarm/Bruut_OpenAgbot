# Onderdelen

Stand december 2026. De oude aandrijving (Quinder-controllers met een Arduino en
een MCP4728-DAC op de gashendel), de EGO-accu, de 230 V-omvormer en de
simpleRTK2B/ZED-F9P zijn eruit.

## Computer
- Jetson Orin Nano 16 GB dev kit, gevoed met 12 V uit de Mean Well DC-DC (zie *Accu en voeding*)

## CAN-bus
- InnoMaker USB2CAN-module: STM32F0 met gs_usb-firmware, ISO1050 geïsoleerde transceiver,
  120 Ω-terminator op een jumper
- Op de Jetson `can1` (`can0` is de eigen mttcan van de Orin), 250 kbit/s
- Op de bus: VESC links (ID 1), VESC rechts (ID 2) en de BatteryLabs-accu
- Driver en autostart: `../innomaker_usb2can_jetson_setup.json`, `../startup_canbus.md`,
  `setup/install_can_autostart.sh`

## Netwerk
- Teltonika-router: wifi/mobiel internet voor de robot, toegang op afstand via Tailscale (`../tailscale.md`)

## Aandrijving (achter)
- 2x Quinder 8" 48 V 550 W naafmotor (`specs_hub_motor.json`)
- 2x VESC Classic 100V op CAN (zie `VESC/`)

## Besturing (voor)
- 2 gestuurde voorwielen, elk een NEMA34-stappenmotor met HBS86H-driver
- Arduino UNO R4 Minima over USB-serieel (`Arduino/`)

## Accu en voeding
- BatteryLabs MBH3+: 14S13P, 51,1 V nominaal (vol 58,8 V, leeg 39,2 V), 50 Ah,
  Nor-off BMS (aan via de key-pin), praat op dezelfde CAN-bus
- 48 V-bus voedt de VESC's en de stappenmotordrivers
- Mean Well DDR-120C-12 DC-DC (DIN-rail, ingang 33,6–67,2 V, 12 V / 10 A, 4 kVdc geïsoleerd)
  voor de Jetson en de router; uit onder 33 V, vol vermogen vanaf 43,2 V
- Nog te meten: wat de accu doet bij teruglevering (regen) in een vol pak:
  schakelt de BMS af, of zakt de toegestane laadstroom in 0x38F naar nul?

## Positie
- ArduSimple simpleRTK4 Dual met u-blox ZED-X20D (HDG 2.01): RTK-positie, heading (THS) en snelheid op 25 Hz
  (release notes: `ZED-X20D_HDG201_RN_UBXDOC-304424225-21633.pdf`)
- RTK-correcties via NTRIP

## Camera
- Daheng / Venus USB3 industriële kleurencamera (`camera_type: "gx"`, `Venus USB3.0 Industrial Color Camera.md`)
- Alternatief: Arducam UC-852 (`Arducam UC 852.md`) of RTSP-stromen

## Nog niet in gebruik
- IMU BNO086 (`IMU.md`); de software leest hem nog niet uit
