#!/usr/bin/env python3
"""
CAN-monitor: laat alles zien wat er op de CAN-bus langskomt, met de VESC's en
de BatteryLabs-accu uitgelezen. Elk ID één regel: aantal, frequentie, ruwe
bytes en de waarden. Draait los van de app; meekijken mag terwijl die draait.

Gebruik (op de Jetson, bus moet al aan staan, zie setup/information/startup_canbus.md):
    python3 Single_script_code/can_monitor.py                  # can1, live tabel
    python3 Single_script_code/can_monitor.py --log can.csv    # ook elk frame naar csv
    python3 Single_script_code/can_monitor.py --channel can0

Stoppen: Ctrl+C. Nodig: pip install python-can
"""

import argparse
import csv
import struct
import sys
import time
from datetime import datetime

try:
    import can
except ImportError:
    sys.exit("python-can ontbreekt: pip install python-can")

REFRESH_S = 0.5

# ─────────────────────────────────────────────
# VESC: extended ID = commando << 8 | VESC-ID, alles big-endian
# ─────────────────────────────────────────────
def vesc_status1(d):
    erpm, cur, duty = struct.unpack_from(">ihh", d)
    return f"eRPM {erpm}  motorstroom {cur / 10:.1f} A  duty {duty / 1000:.3f}"

def vesc_status2(d):
    ah, ah_ch = struct.unpack_from(">ii", d)
    return f"verbruikt {ah / 1e4:.4f} Ah  teruggeladen {ah_ch / 1e4:.4f} Ah"

def vesc_status3(d):
    wh, wh_ch = struct.unpack_from(">ii", d)
    return f"verbruikt {wh / 1e4:.4f} Wh  teruggeladen {wh_ch / 1e4:.4f} Wh"

def vesc_status4(d):
    t_fet, t_mot, i_in, pid = struct.unpack_from(">hhhh", d)
    return f"FET {t_fet / 10:.1f} °C  motor {t_mot / 10:.1f} °C  accustroom {i_in / 10:.1f} A  pid {pid / 50:.1f}"

def vesc_status5(d):
    tacho, v_in = struct.unpack_from(">ih", d)
    return f"accu {v_in / 10:.1f} V  tacho {tacho}"

def vesc_status6(d):
    a1, a2, a3, ppm = struct.unpack_from(">hhhh", d)
    return f"adc {a1 / 1000:.3f} {a2 / 1000:.3f} {a3 / 1000:.3f}  ppm {ppm / 1000:.3f}"

def vesc_boot(d):
    return "opgestart: " + bytes(d).split(b"\0")[0].decode("ascii", "replace")

VESC_CMDS = {
    9: ("STATUS_1", vesc_status1),
    14: ("STATUS_2", vesc_status2),
    15: ("STATUS_3", vesc_status3),
    16: ("STATUS_4", vesc_status4),
    27: ("STATUS_5", vesc_status5),
    58: ("STATUS_6", vesc_status6),
    57: ("NOTIFY_BOOT", vesc_boot),
    3: ("SET_RPM (van de app)", lambda d: f"eRPM {struct.unpack_from('>i', d)[0]}"),
    5: ("PROCESS_SHORT_BUFFER", lambda d: ""),
    8: ("PING", lambda d: ""),
    18: ("PONG", lambda d: ""),
}

# ─────────────────────────────────────────────
# BatteryLabs: standaard 11-bit ID, little-endian (CAN BSI Guide v2.4)
# ─────────────────────────────────────────────
STATES = {10: "Standby", 20: "Ready", 30: "Disengaged", 40: "Ontladen", 50: "Laden", 70: "ERROR"}

def bl_pack1(d):
    soc, volt, soc_act, n_act, n_pas = struct.unpack_from("<BIBBB", d)
    return f"SOC {soc}%  {volt / 1024:.2f} V  SOC actief {soc_act}%  accu's actief {n_act} / passief {n_pas}"

def bl_pack2(d):
    state, cur, lader, soc_max, soc_min, t_max, t_min = struct.unpack_from("<BhBBBBB", d)
    return (f"{STATES.get(state, state)}  stroom {cur} A  lader {'ja' if lader else 'nee'}  "
            f"SOC {soc_min}-{soc_max}%  temp {t_min - 55}-{t_max - 55} °C")

def bl_pack3(d):
    v_ch, i_ch, i_dis, v_dis = struct.unpack_from("<HHHH", d)
    return (f"max laden {v_ch / 10:.1f} V {i_ch / 10:.1f} A  "
            f"max ontladen {i_dis / 10:.1f} A  min {v_dis / 10:.1f} V")

def bl_individual(d):
    perm, heat, chem, cells, soc, state, cur, temp = struct.unpack_from("<BBBBBBbB", d)
    return (f"toestemming {'ja' if perm == 1 else 'nee'}  {cells}S  SOC {soc}%  "
            f"{STATES.get(state, state)}  stroom {cur} A  temp {temp - 55} °C")

# 0x35x: niet in de BatteryLabs-gids; indeling zoals bij omvormer-accu's (Pylontech/Victron)
def inv_351(d):
    v_ch, i_ch, i_dis, v_dis = struct.unpack_from("<HhhH", d)
    return f"(vermoedelijk) laden {v_ch / 10:.1f} V {i_ch / 10:.1f} A  ontladen {i_dis / 10:.1f} A  min {v_dis / 10:.1f} V"

def inv_355(d):
    soc, soh = struct.unpack_from("<HH", d)
    return f"(vermoedelijk) SOC {soc}%  SOH {soh}%"

def inv_356(d):
    volt, cur, temp = struct.unpack_from("<hhh", d)
    return f"(vermoedelijk) {volt / 100:.2f} V  stroom {cur / 10:.1f} A  temp {temp / 10:.1f} °C"

def inv_35a(d):
    return "(vermoedelijk) alarmen: geen" if not any(d) else f"(vermoedelijk) ALARM/waarschuwing bits {bytes(d).hex(' ')}"

STD_IDS = {
    0x18F: ("Accu PACK DATA 1", bl_pack1),
    0x28F: ("Accu PACK DATA 2", bl_pack2),
    0x38F: ("Accu PACK DATA 3", bl_pack3),
    0x351: ("Accu 0x351", inv_351),
    0x355: ("Accu 0x355", inv_355),
    0x356: ("Accu 0x356", inv_356),
    0x35A: ("Accu 0x35A", inv_35a),
}


def decode(msg):
    """(naam, uitleg) voor een frame."""
    d = bytes(msg.data)
    aid = msg.arbitration_id
    try:
        if msg.is_extended_id:
            cmd, node = aid >> 8, aid & 0xFF
            if cmd > 0xFF:  # VESC-commando's zijn klein; dit komt van iets anders
                return "onbekend (extended, geen VESC)", ""
            name, fn = VESC_CMDS.get(cmd, (f"VESC cmd {cmd}", lambda _d: ""))
            return f"VESC {node} {name}", fn(d)
        if aid in STD_IDS:
            name, fn = STD_IDS[aid]
            return name, fn(d)
        if 0x48F <= aid <= 0x4FF:  # INDIVIDUAL DATA 1, node 15, 16, ...
            return f"Accu {aid - 0x480} individueel", bl_individual(d)
        if 0x58F <= aid <= 0x5FF:
            return f"Accu {aid - 0x580} SDO-antwoord", ""
        return "onbekend", ""
    except struct.error:
        return "te kort frame", ""


def fmt_id(msg):
    return f"{msg.arbitration_id:08X}" if msg.is_extended_id else f"     {msg.arbitration_id:03X}"


def draw(rows, start, total, errors, channel):
    out = ["\033[H\033[J"]  # scherm leeg
    out.append(f"CAN-monitor {channel}  |  {total} frames in {time.monotonic() - start:.0f} s  |  "
               f"foutframes {errors}  |  Ctrl+C = stoppen\n\n")
    out.append(f"{'ID':>8}  {'aantal':>6}  {'Hz':>5}  {'leeftijd':>8}  {'ruwe bytes':<23}  bericht\n")
    now = time.monotonic()
    for key in sorted(rows, key=lambda k: (not k[1], k[0] & 0xFF if k[1] else 0, k[0])):
        r = rows[key]
        span = r["last"] - r["first"]
        hz = (r["count"] - 1) / span if span > 0 else 0.0
        age = now - r["last"]
        stale = "  <-- STIL" if age > 3 else ""
        out.append(f"{r['id']}  {r['count']:>6}  {hz:>5.1f}  {age:>7.1f}s  {r['raw']:<23}  "
                   f"{r['name']}: {r['text']}{stale}\n")
    sys.stdout.write("".join(out))
    sys.stdout.flush()


def main():
    ap = argparse.ArgumentParser(description="Alles op de CAN-bus live uitlezen")
    ap.add_argument("--channel", default="can1", help="standaard can1 (de USB2CAN-adapter)")
    ap.add_argument("--interface", default="socketcan")
    ap.add_argument("--log", metavar="BESTAND.csv", help="elk frame ook naar dit csv-bestand")
    args = ap.parse_args()

    try:
        bus = can.Bus(interface=args.interface, channel=args.channel)
    except Exception as e:
        sys.exit(f"Kan {args.channel} niet openen: {e}\nStaat de bus aan? ip -details link show {args.channel}")

    log_file = writer = None
    if args.log:
        log_file = open(args.log, "w", newline="", encoding="utf-8")
        writer = csv.writer(log_file)
        writer.writerow(["tijd", "id", "extended", "bytes", "bericht", "waarden"])

    rows, total, errors = {}, 0, 0
    start = last_draw = time.monotonic()
    try:
        while True:
            msg = bus.recv(timeout=0.1)
            now = time.monotonic()
            if msg is not None:
                if msg.is_error_frame:
                    errors += 1
                else:
                    total += 1
                    key = (msg.arbitration_id, msg.is_extended_id)
                    name, text = decode(msg)
                    raw = bytes(msg.data).hex(" ").upper()
                    r = rows.setdefault(key, {"id": fmt_id(msg), "count": 0, "first": now})
                    r.update(count=r["count"] + 1, last=now, raw=raw, name=name, text=text)
                    if writer:
                        writer.writerow([datetime.now().strftime("%H:%M:%S.%f")[:-3],
                                         fmt_id(msg).strip(), int(msg.is_extended_id), raw, name, text])
            if now - last_draw >= REFRESH_S:
                last_draw = now
                draw(rows, start, total, errors, args.channel)
                if log_file:
                    log_file.flush()
    except KeyboardInterrupt:
        pass
    finally:
        bus.shutdown()
        if log_file:
            log_file.close()
            print(f"\nopgeslagen: {args.log}")


if __name__ == "__main__":
    main()
