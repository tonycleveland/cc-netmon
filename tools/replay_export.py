#!/usr/bin/env python3
"""Replay real ccmon exports (the dashboard's "Download raw data" zip) on a PC.

Loads each export into its own data folder under .sim/replay/, then starts the
dashboard for it exactly like tools/simulate.py does. Give two exports (one
from each unit of a job) to get the combined whole-home view.

    python tools/replay_export.py GATEWAY.zip [SATELLITE.zip]          # Ctrl+C to stop
    python tools/replay_export.py A.zip B.zip --check                  # regression check
    python tools/replay_export.py A.zip B.zip --fresh                  # reload the zips

The role of each unit comes from its data (speed tests, DHCP or the device list
mean gateway; backhaul tests mean satellite). "Now" is frozen at the end of the
data, so the report covers the same window it did on the real unit.

--check renders every page, and for the two home runs in
docs/findings-2026-12-04-home-test.md (exports of 2026-12-04 and 2026-12-07)
also checks the diagnosis against what the raw data showed. Checks for fixes not built yet are reported as PENDING
and don't fail the run.

Real exports hold real MAC addresses: keep them in .sim/ (git-ignored).
"""
import argparse
import csv
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
import zipfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "ccmon")
REPLAY = os.path.join(ROOT, ".sim", "replay")
PORTS = {"gateway": 8111, "satellite": 8112}
TABLES = ("events", "pings", "speedtests", "dns", "wifi", "devices", "backhaul",
          "dhcp", "leases", "arp", "meta")
sys.path.insert(0, APP)
from common import SCHEMA  # noqa: E402


def rows_of(z, table):
    """Yield (header, rows) from one CSV in the zip; empty cells become NULL."""
    name = f"{table}.csv"
    if name not in z.namelist():
        return None, []
    f = io.TextIOWrapper(z.open(name), encoding="utf-8", newline="")
    r = csv.reader(f)
    header = next(r, None)
    return header, ([None if v == "" else v for v in row] for row in r)


def peek(zpath):
    """Role, peer name and data span of an export, without loading it."""
    with zipfile.ZipFile(zpath) as z:
        def count(t):
            _, rows = rows_of(z, t)
            return sum(1 for _ in rows)
        meta = dict(rows_of(z, "meta")[1])
        _, bh = rows_of(z, "backhaul")
        peer = next((row[1] for row in bh), None)
        is_sat = peer is not None or (count("speedtests") == 0 and count("devices") == 0
                                      and count("dhcp") == 0)
    return {"role": "satellite" if is_sat else "gateway", "peer": peer, "meta": meta}


def load(zpath, d, fresh):
    """Load an export into d/ccmon.db (skipped if already loaded from the same zip)."""
    stamp = f"{os.path.basename(zpath)} {os.path.getsize(zpath)}"
    marker = os.path.join(d, "source.txt")
    if not fresh and os.path.exists(marker) and open(marker).read() == stamp:
        return
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    t0 = time.time()
    con = sqlite3.connect(os.path.join(d, "ccmon.db"))
    con.executescript(SCHEMA)
    with zipfile.ZipFile(zpath) as z:
        for t in TABLES:
            header, rows = rows_of(z, t)
            if header:
                con.executemany(f"INSERT INTO {t}({','.join(header)}) VALUES({','.join('?' * len(header))})",
                                rows)
    con.commit()
    con.close()
    open(marker, "w").write(stamp)
    print(f"loaded {os.path.basename(zpath)} in {time.time() - t0:.0f} s")


def data_end(d):
    con = sqlite3.connect(os.path.join(d, "ccmon.db"))
    end = con.execute("SELECT MAX(ts) FROM pings").fetchone()[0]
    con.close()
    return float(end or time.time())


def write_conf(d, role, peer_port, customer):
    conf = open(os.path.join(ROOT, "etc", "ccmon.conf")).read()
    conf = (conf.replace("role = gateway", f"role = {role}")
                .replace("peers =", f"peers = 127.0.0.1:{peer_port}" if peer_port else "peers =")
                .replace("port = 80", f"port = {PORTS[role]}")
                .replace("customer = Unassigned", f"customer = {customer or 'Replay'}")
                .replace("site =", "site = " + ("at the main router" if role == "gateway"
                                                 else "at a mesh satellite")))
    open(os.path.join(d, "ccmon.conf"), "w").write(conf)


def get(port, path, timeout=120):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return r.status, r.read()


# ------------------------------------------------------------------ expectations
def et(s):
    """'2026-12-01 23:16:36' in Eastern time (EST all through this test) -> epoch."""
    return datetime.fromisoformat(s + "-05:00").timestamp()


def near(a, b, tol):
    return abs(a - b) <= tol


def incidents(r, verdict=None):
    c = r.get("combined") or {}
    return [i for i in c.get("incidents", []) if verdict is None or i["verdict"] == verdict]


def at(incs, when, tol=10):
    return [i for i in incs if near(i["start"], et(when), tol)]


def loss(r, iface, target):
    return next(t["loss"] for t in r["per_iface"][iface]["targets"] if t["target"] == target)


def outages(r, iface, kind, t0, t1):
    return [e for e in r["events"] if e["iface"] == iface and e["kind"] == kind
            and et(t0) <= e["ts_start"] <= et(t1)]


# (description, pending item number or None if required, check(gateway report, satellite report))
HOME_TEST = (
    "home bench test 2026-12-04", 1796058379.74,  # gateway unit's test_start
    [
        ("combined view: internet line outage Tue 23:16:36, about 36 s", None,
         lambda g, s: any(near(i["dur"], 36, 6) for i in at(incidents(s, "isp"), "2026-12-01 23:16:36"))),
        ("combined view: main router down Tue 07:21:15, about 75 s, one incident", None,
         lambda g, s: [near(i["dur"], 75, 8) for i in at(incidents(s), "2026-12-01 07:21:15")] == [True]
         and at(incidents(s), "2026-12-01 07:21:15")[0]["verdict"] == "router"),
        ("combined view: backhaul drop Wed 19:22:45, about 37 s, one incident", None,
         lambda g, s: [near(i["dur"], 37, 6) for i in at(incidents(s), "2026-12-02 19:22:45")] == [True]
         and at(incidents(s), "2026-12-02 19:22:45")[0]["verdict"] == "backhaul"),
        ("gateway unit: router failure Tue 07:21 is one gateway_down, no internet_down", 3,
         lambda g, s: len(outages(g, "eth0", "gateway_down", "2026-12-01 07:21:00", "2026-12-01 07:23:00")) == 1
         and not outages(g, "eth0", "internet_down", "2026-12-01 07:21:00", "2026-12-01 07:23:00")),
        ("satellite unit: backhaul drop Wed 19:22 counts as one outage on eth0", 4,
         lambda g, s: s["per_iface"]["eth0"].get("incidents") is not None
         and len([i for i in s["per_iface"]["eth0"]["incidents"]
                  if et("2026-12-02 19:22:00") <= i["ts_start"] <= et("2026-12-02 19:24:00")]) == 1),
        ("no setup-period (Mon 12:07-12:29) incidents in the combined view", 5,
         lambda g, s: not [i for i in incidents(s) if i["start"] < et("2026-11-30 12:30:00")]),
        ("gateway unit eth0 -> 1.1.1.1 loss about 0.67% with test windows left out", None,
         lambda g, s: near(loss(g, "eth0", "1.1.1.1"), 0.67, 0.04)),
        ("gateway unit eth0 -> router loss about 0.03% with test windows left out", None,
         lambda g, s: near(loss(g, "eth0", "gateway"), 0.03, 0.03)),
        ("gateway unit: a bad period Tue 06:00 to Wed ~05:00 with peak hourly loss over 7%", 10,
         lambda g, s: any(near(p["start"], et("2026-12-01 06:00:00"), 3 * 3600)
                          and near(p["end"], et("2026-12-02 05:00:00"), 3 * 3600)
                          and p["peak"] > 7 for p in g["bad_periods"])),
    ],
)


def stuck_at(r, iface, when, hours, tol_h=0.2):
    return [p for p in (r.get("stuck") or {}).get(iface, [])
            if near(p["start"], et(when), 120) and near((p["end"] - p["start"]) / 3600, hours, tol_h)]


def counted_outages(r, iface, t0, t1):
    return [e for e in r["events"] if e["iface"] == iface and not e.get("during")
            and e["kind"] in ("internet_down", "gateway_down", "link_down")
            and et(t0) <= e["ts_start"] <= et(t1)]


def median_of(r, iface, which):
    return r["speed"][iface][which][1]


ISP_BLIPS = ("2026-12-04 14:55:54", "2026-12-04 19:28:03", "2026-12-06 12:33:52",
             "2026-12-07 07:42:47")
HOME_TEST_2 = (
    "second home run 2026-12-07", 1796398660.88,  # gateway unit's test_start
    [
        ("combined view: 4 internet-line incidents (Fri 14:55, Fri 19:28, Sun 12:33, Mon 07:42), each <= 12 s",
         None, lambda g, s: [len(at(incidents(s, "isp"), w, 5)) for w in ISP_BLIPS] == [1, 1, 1, 1]
         and len(incidents(s, "isp")) == 4 and all(i["dur"] <= 12 for i in incidents(s, "isp"))),
        ("combined view: no router or backhaul incidents", None,
         lambda g, s: not incidents(s, "router") and not incidents(s, "backhaul")),
        ("satellite unit: one stuck-Wi-Fi period, Fri 20:43:35, about 10.6 h", None,
         lambda g, s: len(s["stuck"].get("wlan0", [])) == 1
         and len(stuck_at(s, "wlan0", "2026-12-04 20:43:35", 10.6)) == 1),
        ("satellite unit: wlan0 loss to the internet about 0.02-0.03%, stuck period left out", None,
         lambda g, s: all(loss(s, "wlan0", t) < 0.05 for t in ("1.1.1.1", "8.8.8.8"))),
        ("satellite unit: no Wi-Fi outage counted during the stuck period", None,
         lambda g, s: not counted_outages(s, "wlan0", "2026-12-04 20:43:00", "2026-12-05 07:23:00")),
        ("satellite unit: report says the monitor's own Wi-Fi stalled", None,
         lambda g, s: any(k == "monitor" and "own Wi-Fi stopped passing traffic" in t
                          for k, t in s["findings"])),
        ("both units at 1000/full: no slow-link warning or caveat", None,
         lambda g, s: not g["link"]["slow"] and not s["link"]["slow"] and not s["link"]["peer_slow"]
         and not g["speed"]["eth0"]["limited"] and not s["backhaul"]["limited"]
         and not any("cable connected" in t for _, t in g["findings"] + s["findings"])),
        ("speed about 720 / 39 Mbps; backhaul about 640-660 Mbps", None,
         lambda g, s: near(median_of(g, "eth0", "down"), 720, 25) and near(median_of(g, "eth0", "up"), 39, 2)
         and near(s["backhaul"]["median"], 650, 30)),
        ("satellite unit: Wi-Fi placement warning (-14 dBm, right next to the access point)", 6,
         lambda g, s: any(k == "placement" for k, _ in s["findings"])),
    ],
)
KNOWN = [HOME_TEST, HOME_TEST_2]


def run_checks(units, info):
    ok = True
    pages = ["/", "/report", "/setup", "/api/info", "/api/status", "/api/network",
             "/api/series?hours=0", "/api/outages?since=0", "/api/report", "/export.zip"]
    for role, port in sorted(units.items()):
        for p in pages:
            try:
                code = get(port, p)[0]
            except Exception as e:
                code = e
            print(f"  {role} :{port}{p} -> {code}")
            ok &= code == 200
    starts = {round(float(i["meta"].get("test_start", 0)), 2) for i in info.values()}
    known = next((k for k in KNOWN if round(k[1], 2) in starts), None)
    if not known:
        print("No stored expectations for these exports: only checked that every page renders.")
        return ok
    if set(units) != {"gateway", "satellite"}:
        print(f"Expectations for '{known[0]}' need both exports.")
        return False
    g, s = (json.loads(get(units[r], "/api/report")[1]) for r in ("gateway", "satellite"))
    print(f"\nExpected results for the {known[0]}:")
    for desc, item, check in known[2]:
        try:
            passed = bool(check(g, s))
        except (KeyError, StopIteration, TypeError, IndexError):
            passed = False
        if item is None:
            print(f"  {'PASS' if passed else 'FAIL'}  {desc}")
            ok &= passed
        else:
            print(f"  {'pending, passes' if passed else 'PENDING'} (item {item})  {desc}")
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("zips", nargs="+", help="one or two ccmon export zips")
    ap.add_argument("--check", action="store_true", help="render all pages, check results, exit")
    ap.add_argument("--fresh", action="store_true", help="reload the zips even if already loaded")
    args = ap.parse_args()
    if len(args.zips) > 2:
        ap.error("give one or two exports")
    info = {}
    for z in args.zips:
        i = peek(z)
        if i["role"] in info:
            ap.error(f"both exports look like the {i['role']} unit")
        info[i["role"]] = dict(i, zip=z)
    for role, i in info.items():
        load(i["zip"], os.path.join(REPLAY, role), args.fresh)
    end = max(data_end(os.path.join(REPLAY, r)) for r in info)
    # unit names: the satellite's backhaul rows name the gateway unit
    gw_name = (info.get("satellite") or {}).get("peer") or "cc-netmon-1"
    names = {"gateway": gw_name, "satellite": "cc-netmon-2" if gw_name == "cc-netmon-1" else "satellite-unit"}
    procs, units = [], {}
    for role, i in info.items():
        d = os.path.join(REPLAY, role)
        other = "satellite" if role == "gateway" else "gateway"
        write_conf(d, role, PORTS[other] if other in info else None, i["meta"].get("customer"))
        env = dict(os.environ, CCMON_DATA=d, CCMON_CONF=os.path.join(d, "ccmon.conf"),
                   CCMON_NOW=str(end), CCMON_UNIT=names[role])
        procs.append(subprocess.Popen([sys.executable, "web.py"], cwd=APP, env=env))
        units[role] = PORTS[role]
    try:
        for port in units.values():
            for _ in range(60):
                try:
                    get(port, "/api/info", timeout=2)
                    break
                except Exception:
                    time.sleep(0.5)
        if args.check:
            sys.exit(0 if run_checks(units, info) else 1)
        print("\n" + "   ".join(f"{r.capitalize()} ({names[r]}): http://127.0.0.1:{p}/"
                                for r, p in sorted(units.items())) + "   Ctrl+C to stop")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()


if __name__ == "__main__":
    main()
