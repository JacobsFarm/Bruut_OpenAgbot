# CAN wiring: Innomaker USB2CAN → VESC Classic 100V

Innomaker USB2CAN Module (bare board, DB9 male, micro-USB) on a Jetson, talking to a VESC Classic 100V over CAN at 250 kbit/s.

> **Never connect Pin 1 to 5 volt on the VSEC, its a 5 V output on both connectors.** The Innomaker is USB-powered, the VESC is battery-powered. Linking those two pins puts two supplies against each other, will blow up the controller and computer.

## Connect these 3 wires

```text
INNOMAKER DB9 (male)         VESC CLASSIC  CAN, 4-pin JST-GH 1.25 mm

pin 7  CAN_H   ───────────── pin 2  CANH    ┐ twisted pair
pin 2  CAN_L   ───────────── pin 3  CANL    ┘
pin 3  CAN_GND ───────────── pin 4  GND

pin 1  5V      ─ leave open ─ pin 1  +5V
DB9 pins 4, 5, 6, 8, 9: NC
```
<img width="1110" height="339" alt="Innomaker USB2CAN diagram" src="https://github.com/user-attachments/assets/e1c7bbeb-e966-41a6-a4b0-565d36d54047" />

| Innomaker DB9 | Function | VESC CAN | Function |
|---|---|---|---|
| pin 7 | CAN_H, dominant high | pin 2 | CANH, ±60 V |
| pin 2 | CAN_L, dominant low | pin 3 | CANL, ±60 V |
| pin 3 | CAN_GND | pin 4 | GND, 1 A |
| pin 1 | 5 V out — only live if R9 is fitted | pin 1 | +5 V out, 1 A — **do not connect** |

- **Run CAN_H and CAN_L as a twisted pair**, roughly one turn per 2 cm.
- **The ground wire is not optional.** The Innomaker's transceiver is isolated (ISO1050); without CAN_GND it has no reference against the VESC and you get random error frames.
- Keep the CAN cable away from the phase wires — crossing at right angles is fine, running parallel is not. Alongside the motor, use shielded cable and ground the shield at one end only.
- Wire colours are free; nothing in the VESC depends on them.

## No open end

A CAN bus is a straight line with 120 Ω between CAN_H and CAN_L at **each** end. A wire left dangling reflects the signal and produces bit errors as soon as speed or length goes up.

Adding more VESCs later: daisy-chain wheel to wheel, stubs under 30 cm, and only the **two outermost** nodes get a resistor. With the Jetson at one end, the last VESC in the chain is the other.

## Termination

| Side | What to do |
|---|---|
| Innomaker USB2CAN Module | 120 Ω is on the board. Fit the jumper next to the DB9 — manual p. 11, *Enable 120 Ohm Resistor*. It usually ships disabled. |
| VESC Classic 100V | No termination on the board (not in the datasheet, confirmed by measurement). Solder a plain 120 Ω ¼ W across pins 2 and 3 of the JST-GH connector, or use a T-splitter with a resistor. |

Measure across CAN_H and CAN_L with the battery disconnected and USB unplugged:

| Reading | Meaning |
|---|---|
| open / very high | no termination at all |
| ≈ 120 Ω | one end terminated, the other still missing |
| ≈ 60 Ω | both ends terminated — this is what you want |

Also check CAN_H→GND and CAN_L→GND: both must be high impedance. If not, there's a solder bridge in the DB9.

## BatteryLabs batteries on the same bus

The MBH3+ has CAN on two of the thin wires of its AS150U-M cable. Power, key and fuses: [README_wiring.md](README_wiring.md).

> **Check before connecting.** The batteries run at **250 kbit/s** and so does the code. A VESC still on its default 500 kbit/s, or a Jetson where the steps below were not done, fills the whole bus with errors. Connect the battery CAN wires only when everything is on 250k.

| Battery cable | Function | Innomaker DB9 | VESC CAN |
|---|---|---|---|
| thin **red** (pin 2) | CAN_H | pin 7 | pin 2 |
| thin **black** (pin 3) | CAN_L | pin 2 | pin 3 |
| thick black − | ground reference | via VESC GND to pin 3 | pin 4 (already on battery −) |

Thin black is CAN_L, **not** ground, and yellow is not used. There is no separate CAN ground wire in the battery cable: battery − is the ground.

Bus order and termination follow the main harness in `openagbot-CADdesigns/smart-panel/wiring/can`:

```text
[120 Ω] Jetson adapter ── VESCs ── battery ── other CAN devices ── end plug [120 Ω]
        (jumper ON)
```

- The battery has **no termination** and the VESCs get none: only the Jetson adapter and the end plug.
- In that harness CAN H is **yellow** and CAN L is **green**: battery thin red goes to yellow, thin black to green.
- One straight line, twisted pair, stubs under 30 cm. Ground the cable shield at one end only.

### Switching an existing robot to 250k

Do all steps in one go, with the wheels off the ground. The code and scripts already default to 250k.

1. Both VESCs, over **USB**, VESC Tool *App Settings → General*: `CAN_BAUD_250K`, write with ↑A, verify with ↓A.
2. `data/config.json` on the robot (not in git): `vesc.can_bitrate` = `250000`.
3. Reinstall the CAN service, otherwise it keeps setting the old rate at boot: `sudo bash setup/install_can_autostart.sh`.
4. Check: `ip -details link show can1` says `bitrate 250000`, and `candump can1` shows the VESC frames.

### What the battery sends

Standard **11-bit** IDs, little endian, every 1000 ms. Source: BatteryLabs CAN BSI Guide v2.4, checked against a recording on the robot.

| ID | Contents |
|---|---|
| `0x18F` | SOC (all / active batteries), voltage (÷1024), number of active / passive batteries |
| `0x28F` | state (10 Standby, 20 Ready, 30 Disengaged, 40 discharging, 50 charging, 70 Error), current in whole A (+ = discharging), charger, min/max SOC, min/max temperature (−55) |
| `0x38F` | what the battery allows right now: max charge voltage and current, max discharge current, min voltage (all ÷10) |
| `0x48F` + n | per battery: permission to join, heating, cells, SOC, state, current, temperature |
| `0x351`, `0x355`, `0x356`, `0x35A` | inverter format (Victron/Pylontech), not in the guide; `0x356` has the current in 0.1 A (− = discharging) and the temperature in 0.1 °C, `0x35A` the alarm bits |

The master is node 15, further batteries 16, 17, …

**In the app:** `app/hardware/batterylabs_can.py` reads all of this. When the battery talks, the dashboard and both logs take voltage, current (the whole pack, Jetson included) and SOC from the battery itself; otherwise they fall back to the estimate from the VESCs. The column `Accu_bron` in the trip log says which one (`accu` / `vesc`). Warnings: Error / Disengaged / Standby, passive batteries, alarm bits, current close to the allowed limit, temperature within 5 °C of the datasheet limits, and a battery that stops sending.

**Battery guard** (`BatteryGuard`, settings in `battery.protection`): the goal is that the battery never cuts the power itself, because then the Jetson goes down too.

| Level | When | What the robot does |
|---|---|---|
| warn | current above 65% of what the battery allows now (`0x38F`), SOC ≤ 10%, battery allows less than 30 A, temperature near the limits, battery stops sending | orange bar on every tab, event in the drive log; drives normally |
| slow down | current above 80% of the allowed current (down to 40% of top speed at 100%), SOC ≤ 5%, voltage within 1.5 V of the minimum | lower top speed; recovers 10% per second |
| stop | Error, Disengaged, Standby, charger connected (charging while standing still for more than 10 s; charging while rolling is regen downhill and does not stop), battery allows less than 15 A, SOC ≤ 3%, current over 100% for more than 5 s (held for 10 s) | drive fault: stands still, missions end, red bar |

When the battery does not talk on CAN, the guard does nothing and the robot drives as before. `"enabled": false` keeps the warnings but never slows down or stops.

**Consumption:** the app adds up current × voltage from the battery every 0.2 s (`Pak_verbruikt_Wh` in the logs, since the app started) and splits the power into wheels and everything else (`Overig_W`: Jetson, steering, camera). The remaining time is the energy left down to `battery.reserve_pct` (default 10%) divided by the average power of the last 5 minutes; the energy left comes from the remaining Ah the battery reports, otherwise from SOC × `capacity_ah`. The trip log also has the totals per trip: `Rit_Wh`, `Rit_Wh_per_km` and, for AB and field missions, `Rit_Wh_per_ha` (distance × working width, headland included, so the area is an upper bound).

The app also asks each battery, one question every 2 s, for capacity, SOH, cycles and Wh since charging (SDO read, `0x600` + node). These are read requests only. Turn them off with `battery.can_sdo_poll` = `false`.

To see everything on the bus, decoded: `python3 Single_script_code/can_monitor.py` (add `--log can.csv` to record).

## Bring it up on the Jetson

The module is a gs_usb SocketCAN device. Everything on this bus runs at 250 kbit/s; a new VESC defaults to 500 kbit/s and must be changed first.

**On the Jetson Orin Nano (JetPack 6) the adapter is `can1`, not `can0`.** `can0` is the Orin's own CAN controller (mttcan). JetPack 6 also ships without `gs_usb`, so the driver is built with DKMS. The full steps are in [setup/information/innomaker_usb2can_jetson_setup.json](../setup/information/innomaker_usb2can_jetson_setup.json). The backend uses `vesc.can_channel` = `can1` from `data/config.json`.

```bash
sudo ip link set can1 down
sudo ip link set can1 type can bitrate 250000 loopback off
sudo ip link set can1 up
candump can1
```

`restart-ms` is not supported by gs_usb — `ip link set can1 up` fails with *"Device doesn't support restart from Bus Off"* if you pass it. After a bus-off, take the interface down and up again with the commands above.

## VESC Tool

*App Settings → General*:

| Setting | Value |
|---|---|
| CAN Baud Rate | `CAN_BAUD_250K` |
| CAN Mode | `VESC` |
| VESC ID | `1`, `2`, `3`, `4` — unique per controller |
| Can Status Rate 1 | `50` Hz, tick **Status 1** |
| Can Status Rate 2 | `5` Hz, tick **Status 4** and **Status 5** |

Status 1 at 50 Hz is the control loop; the rest belongs on the slow group. Four VESCs × 5 messages × 50 Hz is about half of the bus at 250k; Status 1 fast and the rest at 5 Hz is about 15%.

> **Write with ↑A, not ↑M.** VESC Tool keeps motor and app configuration separate, each with its own toolbar buttons. Writing App Settings with the motor-config button (↑M) silently discards them — the screen keeps showing your ticks while the controller never received them. Verify with ↓A: if the boxes survive a read-back, it landed.

## What comes over the bus

Extended IDs, built as `command << 8 | VESC ID`. For VESC ID 1:

| ID | Command | Contents |
|---|---|---|
| `0x901` | 9, STATUS | eRPM, motor current, duty — 50 Hz |
| `0x1001` | 16, STATUS_4 | temperatures, motor current |
| `0x1B01` | 27, STATUS_5 | input voltage, tacho |
| `0x3901` | 57, NOTIFY_BOOT | payload is the ASCII hardware name, sent once at power-up |

Status 1, all big-endian:

| Bytes | Value |
|---|---|
| 0–3 | eRPM, int32 |
| 4–5 | motor current, int16, ÷10 → A |
| 6–7 | duty cycle, int16, ÷1000 → fraction |

The Quinder has 20 poles = 10 pole pairs, so wheel RPM = eRPM ÷ 10. At standstill expect `00 00 00 00 00 00 FF FC`: zero rpm, zero current, −0.4% duty of noise around zero.

A useful check that does not depend on any status setting — ping controller 1 and watch for a reply:

```bash
cansend can1 00001101#00
```

## Troubleshooting

| Symptom | Cause |
|---|---|
| Rising `bus-errors` | missing ground wire, CAN_H/CAN_L swapped, or termination |
| `state BUS-OFF` / `ERROR-PASSIVE` | bitrate mismatch between the two ends |
| Silence, all counters zero | the VESC is not sending — Status boxes not ticked, or written with ↑M |
| A single frame at power-up, then nothing | NOTIFY_BOOT works, so the link is fine; it is the status config |

Check with `ip -details -statistics link show can1`. Note that a `cansend` on a bus with no second node **always** fails: nobody acknowledges the frame, the TX error counter climbs and the interface goes bus-off. That is CAN working as designed, not a broken adapter. Use `loopback on` to test the adapter by itself.

## Cable build

The module has a DB9 male, so you need a female solder-cup connector. For the VESC side, cut a ready-made VESC CAN lead in half: it already has crimped 1.25 mm JST-GH contacts, which are hard to crimp well by hand.

---

Sources: Innomaker USB2CAN Device UserManual v2.0 §4.1 (pinout, 120 Ω jumper); VESC Classic 100V datasheet rev. April 2026, table 2; ISO 11898-2:2016.

Full Dutch version with diagram: [can_vesc_bedrading.html](can_vesc_bedrading.html)
