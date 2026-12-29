"""Import older CSV logs into the database (optional).

Usage (inside the web container, see README):
    python -m scripts.import_csv --node "My Repeater" /import/*.csv --dry-run
    python -m scripts.import_csv --node "My Repeater" /import/*.csv

--node accepts a node name (as heard on the mesh) or a public key / key prefix.
If the node hasn't been heard yet, pass --pubkey with its full 64-char key and --node as its name.

Columns are matched by name, case-insensitive. Recognised (first match wins):
  time:     timestamp, time, datetime, date_time, ts, iso
  voltage:  bat_v, battery_v, voltage, volts, battery, bat, bat_mv (mV auto-detected)
  uptime:   uptime_s, uptime, uptime_secs
  snr pc:   snr_pc, snr_local, snr_here, local_snr, snr
  snr rpt:  snr_rpt, snr_remote, remote_snr, snr_repeater, last_snr
  rssi:     rssi_pc / rssi_local, rssi_rpt / rssi_remote
  noise:    noise_floor, noise
Rows with no voltage (failed polls) are imported as missed readings.
Re-running is safe: rows already imported are skipped.
"""
import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from app import db

ALIASES = {
    "ts": ["timestamp", "time", "datetime", "date_time", "ts", "iso", "time_iso", "utc"],
    "bat": ["bat_v", "battery_v", "voltage", "volts", "battery", "bat", "bat_mv", "battery_mv"],
    "uptime": ["uptime_s", "uptime", "uptime_secs", "uptime_seconds"],
    "snr_pc": ["snr_pc", "snr_local", "snr_here", "local_snr", "snr_at_pc", "snr"],
    "snr_rpt": ["snr_rpt", "snr_remote", "remote_snr", "snr_repeater", "snr_at_repeater", "last_snr"],
    "rssi_pc": ["rssi_pc", "rssi_local", "local_rssi", "rssi"],
    "rssi_rpt": ["rssi_rpt", "rssi_remote", "remote_rssi", "last_rssi"],
    "noise": ["noise_floor", "noise"],
}


# Looser fallback: substrings, checked after exact names.
FUZZY = [
    ("snr_rpt", ("snr",), ("remote", "rpt", "repeater", "far")),
    ("snr_pc", ("snr",), ()),
    ("rssi_rpt", ("rssi",), ("remote", "rpt", "repeater", "far")),
    ("rssi_pc", ("rssi",), ()),
    ("bat", ("volt", "bat"), ()),
    ("uptime", ("uptime",), ()),
    ("ts", ("time", "date"), ()),
    ("noise", ("noise",), ()),
]


# Counter columns copied straight across when the CSV has them (CSV name -> DB column).
EXTRA = {
    "tx_queue_len": "tx_queue", "nb_recv": "nb_recv", "nb_sent": "nb_sent",
    "airtime": "airtime_s", "rx_airtime": "rx_airtime_s", "sent_flood": "sent_flood",
    "sent_direct": "sent_direct", "recv_flood": "recv_flood", "recv_direct": "recv_direct",
    "flood_dups": "flood_dups", "direct_dups": "direct_dups", "recv_errors": "recv_errors",
}
TRIES_RE = re.compile(r"after (\d+) tr", re.I)


def match_columns(header):
    low = {h.strip().lower(): h for h in header}
    out = {}
    for key, names in ALIASES.items():
        for n in names:
            if n in low and low[n] not in out.values():
                out[key] = low[n]
                break
    for key, must_any, also_any in FUZZY:
        if key in out:
            continue
        for lname, orig in low.items():
            if orig in out.values():
                continue
            if any(m in lname for m in must_any) and (not also_any or any(a in lname for a in also_any)):
                out[key] = orig
                break
    return out


def parse_ts(s: str, tz) -> int | None:
    s = s.strip()
    if not s:
        return None
    try:
        v = float(s)
        return int(v / 1000 if v > 1e12 else v)
    except ValueError:
        pass
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            d = datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
            if d.tzinfo is None:
                d = d.replace(tzinfo=tz)
            return int(d.timestamp())
        except ValueError:
            continue
    return None


def num(s):
    try:
        return float(s) if s not in (None, "", "None", "nan") else None
    except ValueError:
        return None


def find_node(conn, ident, pubkey):
    if pubkey:
        pubkey = pubkey.lower()
        conn.execute("INSERT OR IGNORE INTO nodes(pubkey,name,type,first_heard) VALUES(?,?,2,?)",
                     (pubkey, ident, db.now()))
        return pubkey
    rows = conn.execute("SELECT pubkey,name FROM nodes WHERE name=? OR alias=? OR pubkey LIKE ?",
                        (ident, ident, ident.lower() + "%")).fetchall()
    if len(rows) != 1:
        sys.exit(f"Node '{ident}' matched {len(rows)} nodes. Use --pubkey with the full key.")
    return rows[0]["pubkey"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--node", required=True)
    ap.add_argument("--pubkey")
    ap.add_argument("--tz", default=os.environ.get("TZ") or "UTC", help="timezone for timestamps without one")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    tz = ZoneInfo(a.tz)

    db.init()
    conn = db.connect()
    pk = find_node(conn, a.node, a.pubkey)
    ok_n = miss_n = skip_n = 0
    for path in a.files:
        with open(path, newline="") as f:
            rd = csv.DictReader(f)
            cols = match_columns(rd.fieldnames or [])
            low = {h.strip().lower(): h for h in (rd.fieldnames or [])}
            extra_cols = {low[k]: v for k, v in EXTRA.items() if k in low and low[k] not in cols.values()}
            print(f"{path}: columns -> {json.dumps(cols)}")
            if extra_cols:
                print(f"  plus counters: {', '.join(extra_cols)}")
            if "ts" not in cols or "bat" not in cols:
                sys.exit("  no timestamp/voltage column recognised - rename the CSV headers to match the list at the top of this script")
            for row in rd:
                ts = parse_ts(row.get(cols["ts"], ""), tz)
                if ts is None:
                    skip_n += 1
                    continue
                bat = num(row.get(cols.get("bat")))
                if bat is not None and bat > 100:  # millivolts
                    bat = bat / 1000.0
                if a.dry_run:
                    if bat is None:
                        miss_n += 1
                    else:
                        ok_n += 1
                    continue
                if bat is None:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO polls(pubkey,ts,attempt,ok,final,source,error) "
                        "VALUES(?,?,3,0,1,'csv','missed (imported)')", (pk, ts))
                    miss_n += cur.rowcount
                    continue
                up = num(row.get(cols.get("uptime")))
                fields = {
                    "bat_v": bat, "uptime_s": int(up) if up is not None else None,
                    "snr_pc": num(row.get(cols.get("snr_pc"))), "snr_rpt": num(row.get(cols.get("snr_rpt"))),
                    "rssi_pc": num(row.get(cols.get("rssi_pc"))), "rssi_rpt": num(row.get(cols.get("rssi_rpt"))),
                    "noise_floor": num(row.get(cols.get("noise"))),
                }
                for csv_name, db_col in extra_cols.items():
                    v = num(row.get(csv_name))
                    fields[db_col] = int(v) if v is not None else None
                names = ",".join(fields)
                cur = conn.execute(
                    f"INSERT OR IGNORE INTO readings(pubkey,ts,source,{names},raw_json) "
                    f"VALUES(?,?,'csv',{','.join('?' * len(fields))},?)",
                    (pk, ts, *fields.values(), json.dumps(row)))
                if cur.rowcount:
                    m = TRIES_RE.search(row.get("note") or "")
                    conn.execute("INSERT OR IGNORE INTO polls(pubkey,ts,attempt,ok,final,source) "
                                 "VALUES(?,?,?,1,0,'csv')", (pk, ts, int(m.group(1)) if m else 1))
                ok_n += cur.rowcount
    verb = "would import" if a.dry_run else "imported"
    print(f"{verb}: {ok_n} readings, {miss_n} missed; {skip_n} rows skipped (bad time)")


if __name__ == "__main__":
    main()
