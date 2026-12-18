# Setup-informatie

Notities voor de Jetson en de hardware van Bruut. De onderdelenlijst staat in
[Specs hardware/hardware.md](Specs%20hardware/hardware.md).

| Bestand | Waarover |
|---|---|
| [autostart.md](autostart.md) | App automatisch starten bij het opstarten van de Jetson |
| [startup_canbus.md](startup_canbus.md) | CAN-bus (`can1`, 250 kbit/s) aanzetten en controleren |
| [innomaker_usb2can_jetson_setup.json](innomaker_usb2can_jetson_setup.json) | gs_usb-driver voor de InnoMaker-adapter op JetPack 6 |
| [tailscale.md](tailscale.md) | Op afstand bij de robot via Tailscale |
| [Linux_information.md](Linux_information.md) | Seriële poorten, rechten en kleine Linux-trucs |
| [steppermotor_information.json](steppermotor_information.json), [nema34_hbs86h_speed_benchmark.json](nema34_hbs86h_speed_benchmark.json) | Stappenmotoren van de besturing |
| [VENUS-161-61U3C-M01_camera_info.json](VENUS-161-61U3C-M01_camera_info.json), [info_rtsp_processing.json](info_rtsp_processing.json) | Camera en RTSP |

## GNSS

De ZED-X20D wordt uitgelezen via UBX-berichten in plaats van NMEA (zie
`app/hardware/gps_logic.py`).

## IMU BNO086 (nog niet in gebruik)

| IMU | Jetson 40-pins header |
|---|---|
| 3V3 | pin 1 (3,3 V) |
| SDA | pin 3 (I2C SDA) |
| SCL | pin 5 (I2C SCL) |
| GND | pin 6 |
