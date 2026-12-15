# Autostart: app starten zodra de Jetson stroom krijgt

## Eenmalig installeren

Stop de app als die nog draait (Ctrl+C) en draai in de projectmap:

```bash
sudo bash setup/install_can_autostart.sh
sudo bash setup/install_app_autostart.sh
```

Na het aanzetten wacht de app maximaal 60 s op de GPS en de stuur-Arduino. De robot
start altijd stilstaand; rijden of een missie start je zelf in het dashboard.

**Zet de voorwielen recht voordat je de stroom aanzet.** De stuur-Arduino neemt de
stand bij het inschakelen als rechtuit.

## Bediening

| Wat | Commando |
|-----|----------|
| Log live bekijken | `journalctl -u bruut-agbot -f` |
| Status | `systemctl status bruut-agbot` |
| Herstarten (na een update of nieuwe config) | `sudo systemctl restart bruut-agbot` |
| Stoppen tot de volgende herstart | `sudo systemctl stop bruut-agbot` |
| Autostart verwijderen | `sudo bash setup/install_app_autostart.sh --remove` |

- `python3 run.py` weigert te starten zolang de service draait: twee programma's
  mogen nooit dezelfde motoren aansturen. Stop eerst de service.
- GPS of Arduino pas later ingestoken? Herstart de service.
- Is de projectmap verplaatst? Draai het installatiescript opnieuw.
