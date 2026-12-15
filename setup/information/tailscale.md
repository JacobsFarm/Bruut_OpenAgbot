# Tailscale: de robot op afstand openen

Met Tailscale open je het dashboard van de robot vanaf je telefoon of laptop,
ook via 4G. In de code hoeft niets te veranderen: de server luistert al op
`0.0.0.0:8000`.

De Jetson heeft in het veld zelf ook internet nodig (4G-router of hotspot).

## Eenmalig: Jetson

Open een terminal op de Jetson (direct, via SSH of via RustDesk).

1. Installeer Tailscale. Het start daarna vanzelf mee met de Jetson.

   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   ```

2. Meld de Jetson aan. Open de link die verschijnt, log in en klik op **Connect**.
   Deel die link met niemand.

   ```bash
   sudo tailscale up --hostname=bruut
   ```

3. Controleer de verbinding en noteer het adres (`100.x.y.z`).

   ```bash
   tailscale status
   tailscale ip -4
   ```

4. Zet key expiry uit, anders moet je de Jetson na verloop van tijd opnieuw
   aanmelden: ga naar <https://login.tailscale.com/admin/machines>, klik bij
   `bruut` op de drie puntjes en kies **Disable key expiry**.

## Eenmalig: telefoon of laptop

1. Installeer de Tailscale-app.
2. Log in met **hetzelfde account en dezelfde inlogknop** (bv. Google) als op de Jetson.
3. Sta de VPN-verbinding toe en zet de schakelaar aan.
4. Controleer of `bruut` in de lijst staat.

## Elke keer

1. Zet de Jetson aan. Met de autostart (zie [autostart.md](autostart.md)) start
   de app vanzelf. Zonder autostart: `./start.sh` vanuit de projectmap.

2. Zet Tailscale aan op je telefoon en open <http://bruut:8000>
   (of `http://100.x.y.z:8000`).

## Optioneel: HTTPS

Via HTTPS kan het telefoonscherm aan blijven tijdens het rijden; via gewoon
`http` werkt dat niet. Volg de link als Tailscale vraagt om HTTPS aan te zetten,
en gebruik daarna het `https://`-adres dat hij toont.

```bash
sudo tailscale serve --bg 8000
```

## Veiligheid

- **De app heeft geen login.** Iedereen die via Tailscale bij de Jetson kan, kan
  de robot besturen. Gebruik geen `tailscale funnel` en zet poort 8000 niet open
  in je router: dan staat de besturing open op internet.
- **Handmatig rijden** stopt standaard 1,5 s nadat de verbinding wegvalt
  (`manual_timeout_s`).
- **Een autonome missie rijdt door** als jij de verbinding verliest, en de
  stopknop in de app werkt dan niet. Blijf erbij met een fysieke noodstop.
- **Rijd niet via de browser in RustDesk.** Die browser draait op de Jetson zelf
  en kan rijcommando's blijven sturen als jouw verbinding wegvalt.
- **Test de dodemansknop** met de wielen van de grond: rijd langzaam met de
  joystick en zet Tailscale op je telefoon uit terwijl je hem vasthoudt. De
  wielen moeten na ongeveer 1,5 s stoppen.

## Problemen oplossen

| Probleem | Oplossing |
|---|---|
| Naam `bruut` niet gevonden | Gebruik het `100.`-adres uit de Tailscale-app |
| `bruut` staat niet in de lijst | Controleer of beide apparaten hetzelfde account en dezelfde inlogknop gebruiken |
| Verbinding geweigerd | De app draait niet; kijk in de terminal van `./start.sh` |
| Pagina blijft laden | Controleer of Tailscale aan staat en `bruut` online is, en kijk daarna naar de firewall (hieronder) |
| `Network is down` op `can1` | Los van Tailscale: de CAN-bus staat uit. Stop met Ctrl+C en start met `./start.sh` |
| `Permission denied` bij `./start.sh` | Eenmalig `chmod +x start.sh` |

Firewall controleren:

```bash
sudo ufw status
```

Staat daar `active`, laat poort 8000 dan alleen via Tailscale toe:

```bash
sudo ufw allow in on tailscale0 to any port 8000 proto tcp
```
